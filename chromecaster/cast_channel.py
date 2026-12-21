"""Cast v2 control channel: TLS transport, CastMessage protobuf codec and heartbeat.

A Cast connection is a TLS stream to port 8009. Each message is a 4-byte big-endian
length prefix followed by a serialized ``CastMessage`` protobuf whose payload is JSON.
"""

from __future__ import annotations

import json
import logging
import socket
import ssl
import struct
import time
from dataclasses import dataclass, field
from typing import Any, Callable

log = logging.getLogger(__name__)

DEFAULT_PORT = 8009
MAX_FRAME_SIZE = 1 << 22

NS_CONNECTION = "urn:x-cast:com.google.cast.tp.connection"
NS_HEARTBEAT = "urn:x-cast:com.google.cast.tp.heartbeat"
NS_RECEIVER = "urn:x-cast:com.google.cast.receiver"
NS_MEDIA = "urn:x-cast:com.google.cast.media"
NS_WEBRTC = "urn:x-cast:com.google.cast.webrtc"

RECEIVER_ID = "receiver-0"
DEFAULT_SOURCE_ID = "sender-0"

# Field numbers from cast_channel.proto (CastMessage).
_F_PROTOCOL_VERSION = 1
_F_SOURCE_ID = 2
_F_DESTINATION_ID = 3
_F_NAMESPACE = 4
_F_PAYLOAD_TYPE = 5
_F_PAYLOAD_UTF8 = 6
_F_PAYLOAD_BINARY = 7
_PAYLOAD_TYPE_STRING = 0


def encode_varint(value: int) -> bytes:
    """Encode a non-negative integer as protobuf base-128 varint."""
    if value < 0:
        raise ValueError("varint must be non-negative")
    out = bytearray()
    while True:
        byte = value & 0x7F
        value >>= 7
        if value:
            out.append(byte | 0x80)
        else:
            out.append(byte)
            return bytes(out)


def decode_varint(buf: bytes, pos: int = 0) -> tuple[int, int]:
    """Decode a varint at ``pos``; returns ``(value, next_pos)``."""
    result = 0
    shift = 0
    while True:
        if pos >= len(buf):
            raise ValueError("truncated varint")
        byte = buf[pos]
        pos += 1
        result |= (byte & 0x7F) << shift
        if not byte & 0x80:
            return result, pos
        shift += 7
        if shift > 63:
            raise ValueError("varint too long")


def _len_delimited(field_number: int, data: bytes) -> bytes:
    return encode_varint(field_number << 3 | 2) + encode_varint(len(data)) + data


def _varint_field(field_number: int, value: int) -> bytes:
    return encode_varint(field_number << 3) + encode_varint(value)


def encode_cast_message(
    source_id: str,
    destination_id: str,
    namespace: str,
    payload: dict[str, Any],
) -> bytes:
    """Serialize a JSON-payload CastMessage and prefix it with its 4-byte length."""
    body = (
        _varint_field(_F_PROTOCOL_VERSION, 0)  # CASTV2_1_0
        + _len_delimited(_F_SOURCE_ID, source_id.encode("utf-8"))
        + _len_delimited(_F_DESTINATION_ID, destination_id.encode("utf-8"))
        + _len_delimited(_F_NAMESPACE, namespace.encode("utf-8"))
        + _varint_field(_F_PAYLOAD_TYPE, _PAYLOAD_TYPE_STRING)
        + _len_delimited(
            _F_PAYLOAD_UTF8,
            json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8"),
        )
    )
    return struct.pack(">I", len(body)) + body


@dataclass
class CastMessage:
    """A decoded CastMessage."""

    source_id: str
    destination_id: str
    namespace: str
    payload: dict[str, Any] = field(default_factory=dict)
    payload_binary: bytes | None = None

    @property
    def type(self) -> str | None:
        """The ``type`` field of the JSON payload, if any."""
        value = self.payload.get("type")
        return value if isinstance(value, str) else None


def decode_cast_message(data: bytes) -> CastMessage:
    """Decode a ``CastMessage`` protobuf (without the length prefix)."""
    fields: dict[int, Any] = {}
    pos = 0
    length = len(data)
    while pos < length:
        key, pos = decode_varint(data, pos)
        field_number, wire_type = key >> 3, key & 7
        if wire_type == 0:
            fields[field_number], pos = decode_varint(data, pos)
        elif wire_type == 2:
            size, pos = decode_varint(data, pos)
            if pos + size > length:
                raise ValueError("truncated length-delimited field")
            fields[field_number] = data[pos : pos + size]
            pos += size
        elif wire_type == 1:
            pos += 8
        elif wire_type == 5:
            pos += 4
        else:
            raise ValueError(f"unsupported protobuf wire type {wire_type}")
        if pos > length:
            raise ValueError("truncated protobuf field")

    def text(field_number: int) -> str:
        raw = fields.get(field_number, b"")
        return raw.decode("utf-8", "replace") if isinstance(raw, bytes) else ""

    payload: dict[str, Any] = {}
    if _F_PAYLOAD_TYPE not in fields or fields[_F_PAYLOAD_TYPE] == _PAYLOAD_TYPE_STRING:
        raw_json = text(_F_PAYLOAD_UTF8)
        if raw_json:
            try:
                parsed = json.loads(raw_json)
            except ValueError:
                log.debug("Ignoring non-JSON Cast payload: %r", raw_json[:200])
            else:
                if isinstance(parsed, dict):
                    payload = parsed
    return CastMessage(
        source_id=text(_F_SOURCE_ID),
        destination_id=text(_F_DESTINATION_ID),
        namespace=text(_F_NAMESPACE),
        payload=payload,
        payload_binary=fields.get(_F_PAYLOAD_BINARY),
    )


class CastChannel:
    """Synchronous Cast v2 control connection to one device.

    Only one thread should use a channel at a time. Incoming PINGs are answered and
    outgoing PINGs are sent automatically while waiting for messages.
    """

    def __init__(
        self,
        host: str,
        port: int = DEFAULT_PORT,
        *,
        source_id: str = DEFAULT_SOURCE_ID,
        connect_timeout: float = 10.0,
        heartbeat_interval: float = 5.0,
    ) -> None:
        self.host = host
        self.port = port
        self.source_id = source_id
        self.heartbeat_interval = heartbeat_interval
        self._connect_timeout = connect_timeout
        self._sock: ssl.SSLSocket | None = None
        self._buffer = bytearray()
        self._request_id = 0
        self._last_ping = 0.0

    # -- lifecycle ---------------------------------------------------------

    def connect(self) -> CastChannel:
        if self._sock is not None:
            return self
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE  # Cast devices use self-signed certificates.
        try:
            raw = socket.create_connection((self.host, self.port), timeout=self._connect_timeout)
        except OSError as exc:
            raise ConnectionError(f"cannot reach {self.host}:{self.port}: {exc}") from exc
        raw.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        try:
            self._sock = context.wrap_socket(raw, server_hostname=None)
        except (ssl.SSLError, OSError) as exc:
            raw.close()
            raise ConnectionError(f"TLS handshake with {self.host}:{self.port} failed: {exc}") from exc
        self._sock.settimeout(0.25)
        self._last_ping = time.monotonic()
        self.send(RECEIVER_ID, NS_CONNECTION, {"type": "CONNECT"})
        log.debug("Connected to %s:%s", self.host, self.port)
        return self

    def close(self) -> None:
        sock, self._sock = self._sock, None
        if sock is None:
            return
        try:
            sock.sendall(encode_cast_message(self.source_id, RECEIVER_ID, NS_CONNECTION, {"type": "CLOSE"}))
        except OSError:
            pass
        try:
            sock.close()
        except OSError:
            pass

    def __enter__(self) -> CastChannel:
        return self.connect()

    def __exit__(self, *_exc: object) -> None:
        self.close()

    # -- sending -----------------------------------------------------------

    def send(
        self,
        destination_id: str,
        namespace: str,
        payload: dict[str, Any],
        *,
        request_id: bool = False,
    ) -> int | None:
        """Send a JSON message; with ``request_id`` a Cast requestId is attached."""
        if self._sock is None:
            raise ConnectionError("not connected")
        if request_id:
            self._request_id += 1
            payload = {**payload, "requestId": self._request_id}
        frame = encode_cast_message(self.source_id, destination_id, namespace, payload)
        try:
            self._sock.sendall(frame)
        except OSError as exc:
            raise ConnectionError(f"failed to send to Cast device: {exc}") from exc
        log.debug("-> %s [%s] %s", destination_id, namespace, payload)
        return self._request_id if request_id else None

    # -- receiving ---------------------------------------------------------

    def recv(self, timeout: float | None = None) -> CastMessage | None:
        """Return the next application message, or None after ``timeout`` seconds."""
        sock = self._sock
        if sock is None:
            raise ConnectionError("not connected")
        deadline = None if timeout is None else time.monotonic() + timeout
        while True:
            raw = self._pop_frame()
            if raw is not None:
                message = decode_cast_message(raw)
                log.debug("<- %s [%s] %s", message.source_id, message.namespace, message.payload)
                if self._handle_internal(message):
                    continue
                return message
            now = time.monotonic()
            if deadline is not None and now >= deadline:
                return None
            self._maybe_ping(now)
            wait = 0.25 if deadline is None else max(0.01, min(0.25, deadline - now))
            sock.settimeout(wait)
            try:
                chunk = sock.recv(65536)
            except (socket.timeout, ssl.SSLWantReadError):
                continue
            except ssl.SSLError as exc:
                raise ConnectionError(f"TLS error talking to Cast device: {exc}") from exc
            except OSError as exc:
                raise ConnectionError(f"connection to Cast device failed: {exc}") from exc
            if not chunk:
                raise ConnectionError("Cast device closed the connection")
            self._buffer.extend(chunk)

    def wait_for(
        self,
        predicate: Callable[[CastMessage], bool],
        timeout: float = 20.0,
    ) -> CastMessage | None:
        """Wait for the first message matching ``predicate``; None on timeout."""
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            message = self.recv(remaining)
            if message is None:
                return None
            if predicate(message):
                return message

    # -- internals ---------------------------------------------------------

    def _pop_frame(self) -> bytes | None:
        if len(self._buffer) < 4:
            return None
        size = struct.unpack_from(">I", self._buffer, 0)[0]
        if size > MAX_FRAME_SIZE:
            raise ConnectionError(f"Cast frame too large ({size} bytes)")
        if len(self._buffer) < 4 + size:
            return None
        raw = bytes(self._buffer[4 : 4 + size])
        del self._buffer[: 4 + size]
        return raw

    def _maybe_ping(self, now: float) -> None:
        if now - self._last_ping >= self.heartbeat_interval:
            self._last_ping = now
            try:
                self.send(RECEIVER_ID, NS_HEARTBEAT, {"type": "PING"})
            except ConnectionError:
                pass

    def _handle_internal(self, message: CastMessage) -> bool:
        """Handle protocol-level messages; True if the message was consumed."""
        if message.namespace == NS_HEARTBEAT:
            if message.type == "PING":
                self.send(message.source_id, NS_HEARTBEAT, {"type": "PONG"})
            return True
        if message.namespace == NS_CONNECTION and message.type == "CLOSE":
            raise ConnectionError(f"Cast device closed the virtual connection: {message.payload}")
        return False
