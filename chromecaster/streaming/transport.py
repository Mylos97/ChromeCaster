"""UDP media transport and RTCP parsing for Cast Streaming.

All streams of a session share one UDP socket. Outgoing packets go to the
``udpPort`` the receiver assigned in its ANSWER; incoming packets are RTCP
reports the receiver sends back to the same socket:

* Payload-Specific Feedback (PT=206, FMT=15, ``CAST``): checkpoint (ACK) and
  NACK loss fields.
* Payload-Specific Feedback (PT=206, FMT=1): Picture Loss Indication (PLI).
* Receiver Reports (PT=201), Extended Reports (PT=207) and anything else are
  ignored.
"""

from __future__ import annotations

import logging
import socket
import struct
import threading
import time
from dataclasses import dataclass

from .sender import CastStreamSender

log = logging.getLogger(__name__)

RTCP_PT_SR = 200
RTCP_PT_RR = 201
RTCP_PT_PSFB = 206
RTCP_PT_XR = 207
PSFB_FMT_PLI = 1
PSFB_FMT_CAST = 15

_CAST_IDENTIFIER = b"CAST"
_CST2_IDENTIFIER = b"CST2"


@dataclass(frozen=True)
class LossEntry:
    """One Cast feedback loss field (frame id truncated to 8 bits)."""

    frame_id: int
    packet_id: int
    bits: int = 0


@dataclass(frozen=True)
class CastFeedback:
    """A parsed ``CAST`` feedback RTCP packet (ACK checkpoint + NACKs)."""

    media_ssrc: int
    checkpoint_frame_id: int
    losses: tuple[LossEntry, ...] = ()
    playout_delay_ms: int = 0
    acks: tuple[int, ...] = ()
    feedback_count: int = 0

    @property
    def ack_frame_ids(self) -> tuple[int, ...]:
        """Absolute frame ids acknowledged via the optional CST2 bit vector."""
        return tuple(self.checkpoint_frame_id + 2 + ack for ack in self.acks)


@dataclass(frozen=True)
class PictureLossIndicator:
    """A parsed PLI RTCP packet."""

    media_ssrc: int


RtcpEvent = CastFeedback | PictureLossIndicator


def _parse_plausible_cast_feedback(payload: bytes, media_ssrc: int) -> CastFeedback | None:
    # RTCP payload (after the 4-byte common header):
    #   0..3   sender SSRC
    #   4..7   media SSRC
    #   8..11  "CAST"
    #   12     checkpoint frame id (low 8 bits)
    #   13     loss field count
    #   14..15 target playout delay in ms
    #   16..   loss fields (4 bytes each)
    #   ...    optional "CST2" + feedback count + octet count + ACK bit vector
    if len(payload) < 16 or payload[8:12] != _CAST_IDENTIFIER:
        return None
    checkpoint = payload[12]
    loss_count = payload[13]
    playout_delay = struct.unpack_from(">H", payload, 14)[0]
    offset = 16
    if offset + 4 * loss_count > len(payload):
        return None
    losses: list[LossEntry] = []
    for _ in range(loss_count):
        frame_low8, packet_id, bits = struct.unpack_from(">BHB", payload, offset)
        offset += 4
        losses.append(LossEntry(frame_id=frame_low8, packet_id=packet_id, bits=bits))

    acks: list[int] = []
    feedback_count = 0
    if offset + 6 <= len(payload) and payload[offset : offset + 4] == _CST2_IDENTIFIER:
        feedback_count = payload[offset + 4]
        octet_count = payload[offset + 5]
        offset += 6
        if offset + octet_count > len(payload):
            return None
        for index, byte in enumerate(payload[offset : offset + octet_count]):
            for bit in range(8):
                if byte & (1 << bit):
                    acks.append(index * 8 + bit)
    return CastFeedback(
        media_ssrc=media_ssrc,
        checkpoint_frame_id=checkpoint,
        losses=tuple(losses),
        playout_delay_ms=playout_delay,
        acks=tuple(acks),
        feedback_count=feedback_count,
    )


def parse_rtcp_feedback(data: bytes) -> list[RtcpEvent]:
    """Parse a (compound) RTCP packet into Cast feedback and PLI events.

    Unknown or malformed sub-packets are skipped; a truncated or non-RTCP
    buffer simply yields no events.
    """
    events: list[RtcpEvent] = []
    pos = 0
    size = len(data)
    while pos + 4 <= size:
        first, packet_type, length_words = struct.unpack_from(">BBH", data, pos)
        if first >> 6 != 2:
            break
        end = pos + (length_words + 1) * 4
        if end > size:
            break
        if packet_type == RTCP_PT_PSFB:
            fmt = first & 0x1F
            payload = data[pos + 4 : end]
            if len(payload) >= 8:
                media_ssrc = struct.unpack_from(">I", payload, 4)[0]
                if fmt == PSFB_FMT_PLI:
                    events.append(PictureLossIndicator(media_ssrc=media_ssrc))
                elif fmt == PSFB_FMT_CAST:
                    feedback = _parse_plausible_cast_feedback(payload, media_ssrc)
                    if feedback is not None:
                        events.append(feedback)
        pos = end
    return events


class CastMediaTransport:
    """One UDP socket shared by all media streams of a session.

    Sends packets to ``(host, port)`` and runs a daemon thread that receives
    RTCP feedback and dispatches it to the matching stream by SSRC.
    """

    def __init__(self, host: str, port: int) -> None:
        self.host = host
        self.port = int(port)
        self._destination = (host, self.port)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4 << 20)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 1 << 20)
            try:
                # DSCP AF41: interactive video, helps Wi-Fi QoS.
                sock.setsockopt(socket.IPPROTO_IP, socket.IP_TOS, 0x88)
            except OSError:
                pass
            sock.bind(("0.0.0.0", 0))
            sock.settimeout(0.2)
        except OSError:
            sock.close()
            raise
        self._sock = sock
        self._streams: dict[int, CastStreamSender] = {}
        self._streams_lock = threading.Lock()
        self._running = True
        self._lock = threading.Lock()
        self._receiver_thread: threading.Thread | None = None
        self.feedback_packets = 0
        self.rtcp_packets = 0
        self.dispatch_errors = 0
        self.last_feedback_at: float | None = None

    @property
    def local_port(self) -> int:
        return int(self._sock.getsockname()[1])

    def add_stream(self, stream: CastStreamSender) -> None:
        """Register a stream for feedback dispatch and periodic reports."""
        with self._streams_lock:
            if stream.ssrc in self._streams:
                raise ValueError(f"duplicate SSRC {stream.ssrc}")
            self._streams[stream.ssrc] = stream
        stream.attach(self.send)

    @property
    def streams(self) -> list[CastStreamSender]:
        with self._streams_lock:
            return list(self._streams.values())

    def start(self) -> None:
        """Start the RTCP receiver thread (idempotent)."""
        with self._lock:
            if self._receiver_thread is not None:
                return
            self._running = True
            thread = threading.Thread(target=self._receive_loop, name="cast-rtcp-rx", daemon=True)
            self._receiver_thread = thread
        thread.start()

    def send(self, packet: bytes) -> None:
        """Send one raw UDP packet to the receiver's media port."""
        self._sock.sendto(packet, self._destination)

    def send_reports(self) -> None:
        """Send an RTCP Sender Report on every registered stream."""
        for stream in self.streams:
            try:
                stream.send_sender_report()
            except OSError as exc:
                log.debug("Could not send sender report for SSRC %#x: %s", stream.ssrc, exc)

    # -- RTCP receive path -------------------------------------------------

    def _receive_loop(self) -> None:
        while self._running:
            try:
                data, _addr = self._sock.recvfrom(65536)
            except socket.timeout:
                continue
            except OSError:
                if self._running:
                    log.debug("RTCP receive failed", exc_info=True)
                return
            self.rtcp_packets += 1
            try:
                events = parse_rtcp_feedback(data)
            except Exception:  # noqa: BLE001 - malformed network input must never kill the thread
                self.dispatch_errors += 1
                log.debug("Could not parse RTCP packet (%d bytes)", len(data), exc_info=True)
                continue
            for event in events:
                with self._streams_lock:
                    stream = self._streams.get(event.media_ssrc)
                if stream is None:
                    log.debug("Ignoring RTCP for unknown SSRC %#x: %r", event.media_ssrc, event)
                    continue
                try:
                    if isinstance(event, CastFeedback):
                        self.feedback_packets += 1
                        self.last_feedback_at = time.monotonic()
                        log.debug(
                            "Cast feedback: ssrc=%#x checkpoint=%d losses=%s delay=%dms acks=%s",
                            event.media_ssrc,
                            event.checkpoint_frame_id,
                            event.losses,
                            event.playout_delay_ms,
                            event.acks,
                        )
                        stream.on_feedback(
                            event.checkpoint_frame_id,
                            [(loss.frame_id, loss.packet_id, loss.bits) for loss in event.losses],
                        )
                    elif isinstance(event, PictureLossIndicator):
                        log.debug("PLI for SSRC %#x", event.media_ssrc)
                        stream.on_pli()
                except Exception:  # noqa: BLE001
                    self.dispatch_errors += 1
                    log.debug("Failed to dispatch RTCP event %r", event, exc_info=True)

    def close(self) -> None:
        self._running = False
        try:
            self._sock.close()
        except OSError:
            pass
        with self._lock:
            thread, self._receiver_thread = self._receiver_thread, None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=1.0)
        for stream in self.streams:
            stream.close()

    def __enter__(self) -> CastMediaTransport:
        self.start()
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()
