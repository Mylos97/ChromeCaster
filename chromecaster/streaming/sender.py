"""Cast Streaming media sender for one video or audio stream.

Wire format per media packet (following Google's OpenScreen ``cast/streaming``):

* 12-byte RTP header: V=2, marker bit on the last packet of a frame, payload type,
  sequence number, stream clock-rate timestamp (90 kHz video, 48 kHz audio), SSRC.
* 7-byte Cast header: flags (keyframe 0x80 | has-reference 0x40 | extension count),
  frame id (low 8 bits), packet id, last packet id, reference frame id (low 8 bits).
* Optional adaptive-playout-delay extension on the first packet of initial/key frames.
* encrypted payload chunk (at most :data:`MAX_PACKET_PAYLOAD` bytes).

A frame is encrypted as a whole with AES-128-CTR (nonce derived from the frame id) and
then split into packets. Sent frames stay in a retransmit history until the receiver
acknowledges them in an RTCP feedback packet.

Video waits for a keyframe before sending; audio frames are all independent (marked as
keyframes, one encoded audio packet per frame) and are never held back waiting for one.
"""

from __future__ import annotations

import logging
import random
import struct
import threading
import time
from dataclasses import dataclass, replace
from typing import Callable

from ..mirroring import ADAPTIVE_PLAYOUT_DELAY, StreamOffer
from .crypto import FrameCipher, ntp_timestamp

log = logging.getLogger(__name__)

# 1500 (Ethernet MTU) - 20 (IPv4 header) - 8 (UDP header)
MAX_UDP_PACKET = 1500 - 20 - 8
RTP_HEADER_SIZE = 12
CAST_HEADER_SIZE = 7
# Keep 4 bytes of headroom below the MTU limit, as OpenScreen does.
MAX_PACKET_PAYLOAD = MAX_UDP_PACKET - RTP_HEADER_SIZE - CAST_HEADER_SIZE - 4
# Stay below the receiver's limit of 120 unacknowledged frames.
MAX_UNACKED_FRAMES = 100
RETRANSMIT_MIN_INTERVAL_S = 0.02
MAX_PACKET_RETRANSMISSIONS = 2
PACKET_ID_ALL = 0xFFFF

_RTP_FIXED_HEADER = struct.Struct(">BBHII")  # V/P/X/CC, M/PT, sequence, timestamp, SSRC
_CAST_HEADER = struct.Struct(">BBHHB")  # flags, frame id low 8, packet id, last packet id, ref frame id low 8
_ADAPTIVE_LATENCY_EXTENSION = struct.Struct(">HH")  # type/length, delay in ms
_SENDER_REPORT = struct.Struct(">BBHIQIII")  # V/P/RC, PT, length, SSRC, NTP, RTP ts, packets, octets


@dataclass
class SenderStats:
    """Cumulative counters for one stream (copy via ``snapshot()``)."""

    frames_sent: int = 0
    keyframes_sent: int = 0
    packets_sent: int = 0
    bytes_sent: int = 0
    frames_dropped: int = 0
    packets_retransmitted: int = 0
    feedback_messages: int = 0
    nack_entries: int = 0
    pli_requests: int = 0
    late_feedback_ignored: int = 0


class CastStreamSender:
    """Packetizes, encrypts and sends encoded video or audio frames for one SSRC."""

    def __init__(
        self,
        offer: StreamOffer,
        *,
        clock: Callable[[], tuple[int, float]],
        on_keyframe_needed: Callable[[], None] | None = None,
        adaptive_playout_delay: bool = False,
    ) -> None:
        if offer.kind not in ("video", "audio"):
            raise ValueError(f"unsupported stream kind {offer.kind!r}")
        self.offer = offer
        self.kind = offer.kind
        self.is_audio = offer.kind == "audio"
        self.ssrc = offer.ssrc
        self.payload_type = offer.payload_type
        self.clock_rate = offer.clock_rate
        self.target_delay_ms = offer.target_delay_ms
        self.adaptive_playout_delay = adaptive_playout_delay
        self.on_keyframe_needed = on_keyframe_needed

        self._clock = clock
        self._cipher = FrameCipher(offer.key)
        self._iv_mask = offer.iv_mask
        self._send: Callable[[bytes], None] | None = None
        self._lock = threading.Lock()
        self._next_frame_id = 0
        self._checkpoint = -1
        self._sequence = random.randint(0, 0xFFFF)
        self._history: dict[int, list[bytes]] = {}
        self._retransmission_state: dict[tuple[int, int], tuple[float, int]] = {}
        self._stats = SenderStats()
        self._sender_report_sent = False
        # Video must start on a keyframe: the receiver cannot decode anything before
        # one. Audio packets are independently decodable, so they are never gated.
        self._waiting_for_keyframe = not self.is_audio
        self._closed = False

    # -- setup / teardown --------------------------------------------------

    def attach(self, send_packet: Callable[[bytes], None]) -> None:
        """Provide the function used to transmit raw UDP packets."""
        self._send = send_packet

    def close(self) -> None:
        self._closed = True

    # -- introspection -----------------------------------------------------

    def snapshot(self) -> SenderStats:
        with self._lock:
            return replace(self._stats)

    @property
    def checkpoint(self) -> int:
        """Highest frame id the receiver has acknowledged (-1 if none yet)."""
        with self._lock:
            return self._checkpoint

    @property
    def in_flight(self) -> int:
        """Frames sent but not yet acknowledged (or NACKed) by the receiver."""
        with self._lock:
            return self._next_frame_id - 1 - self._checkpoint

    @property
    def next_frame_id(self) -> int:
        with self._lock:
            return self._next_frame_id

    # -- sending -----------------------------------------------------------

    def _timestamp_for(self, pts_ns: int) -> int:
        return (max(pts_ns, 0) * self.clock_rate // 1_000_000_000) & 0xFFFFFFFF

    def send_sender_report(self) -> None:
        """Send an RTCP Sender Report mapping our RTP clock to wall-clock time."""
        send = self._send
        if send is None:
            return
        running_ns, wall_time = self._clock()
        with self._lock:
            packet = _SENDER_REPORT.pack(
                0x80,
                200,
                6,
                self.ssrc,
                ntp_timestamp(wall_time),
                self._timestamp_for(running_ns),
                self._stats.packets_sent & 0xFFFFFFFF,
                self._stats.bytes_sent & 0xFFFFFFFF,
            )
            self._sender_report_sent = True
        try:
            send(packet)
        except OSError as exc:
            log.debug("Could not send RTCP sender report: %s", exc)

    def send_frame(self, data: bytes, pts_ns: int, keyframe: bool) -> bool:
        """Send one encoded frame. Returns False if the frame was dropped."""
        send = self._send
        if send is None:
            raise RuntimeError("CastStreamSender is not attached to a transport")
        if self._closed:
            return False
        if not self._sender_report_sent:
            # The receiver discards media until it has received a sender report.
            self.send_sender_report()

        rtp_timestamp = self._timestamp_for(pts_ns)
        is_keyframe = True if self.is_audio else bool(keyframe)
        request_keyframe = False
        with self._lock:
            if self.is_audio:
                # Audio frames are independent: never drop them because of a stale
                # checkpoint. If feedback was lost, the next one simply jumps forward
                # when the receiver catches up with the current frame id.
                packets = self._build_packets(data, rtp_timestamp, True)
            else:
                unacked = self._next_frame_id - 1 - self._checkpoint
                if unacked >= MAX_UNACKED_FRAMES:
                    # Receiver stopped acknowledging (stalled or very lossy): drop until a
                    # fresh keyframe arrives. Once it does, forget the old unacked frames:
                    # they are already past the playout deadline, and the keyframe lets the
                    # receiver skip over them and re-establish its checkpoint.
                    self._stats.frames_dropped += 1
                    self._waiting_for_keyframe = True
                    if is_keyframe:
                        log.warning(
                            "Receiver stopped acknowledging %d frames; restarting from keyframe %d",
                            unacked,
                            self._next_frame_id,
                        )
                        self._history.clear()
                        self._checkpoint = self._next_frame_id - 1
                        self._waiting_for_keyframe = False
                        packets = self._build_packets(data, rtp_timestamp, True)
                    else:
                        request_keyframe = True
                        packets = []
                elif self._waiting_for_keyframe:
                    if not is_keyframe:
                        self._stats.frames_dropped += 1
                        request_keyframe = True
                        packets = []
                    else:
                        self._waiting_for_keyframe = False
                        packets = self._build_packets(data, rtp_timestamp, True)
                else:
                    packets = self._build_packets(data, rtp_timestamp, is_keyframe)

        if request_keyframe and self.on_keyframe_needed is not None:
            self.on_keyframe_needed()
        for packet in packets:
            try:
                send(packet)
            except OSError as exc:
                log.debug("UDP send failed: %s", exc)
                break
        return bool(packets)

    def _build_packets(self, data: bytes, rtp_timestamp: int, keyframe: bool) -> list[bytes]:
        """Encrypt and packetize one frame. Caller must hold ``self._lock``."""
        frame_id = self._next_frame_id
        reference_id = frame_id if keyframe else max(frame_id - 1, 0)
        include_playout_delay = self.adaptive_playout_delay and self.target_delay_ms > 0 and (
            frame_id == 0
            or (self.is_audio and frame_id % 100 == 0)
            or (not self.is_audio and keyframe)
        )
        encrypted = self._cipher.encrypt(frame_id, self._iv_mask, data)
        chunks = [encrypted[i : i + MAX_PACKET_PAYLOAD] for i in range(0, len(encrypted), MAX_PACKET_PAYLOAD)]
        if not chunks:
            chunks = [b""]
        last_packet_id = len(chunks) - 1
        packets: list[bytes] = []
        for packet_id, chunk in enumerate(chunks):
            marker = 0x80 if packet_id == last_packet_id else 0x00
            has_playout_delay = include_playout_delay and packet_id == 0
            rtp = _RTP_FIXED_HEADER.pack(
                0x80,
                marker | self.payload_type,
                self._sequence,
                rtp_timestamp,
                self.ssrc,
            )
            self._sequence = (self._sequence + 1) & 0xFFFF
            cast = _CAST_HEADER.pack(
                (0x80 if keyframe else 0x00) | 0x40 | int(has_playout_delay),
                frame_id & 0xFF,
                packet_id,
                last_packet_id,
                reference_id & 0xFF,
            )
            extension = (
                _ADAPTIVE_LATENCY_EXTENSION.pack((1 << 10) | 2, self.target_delay_ms)
                if has_playout_delay
                else b""
            )
            packets.append(rtp + cast + extension + chunk)

        self._next_frame_id += 1
        self._history[frame_id] = packets
        expired = frame_id - 2 * MAX_UNACKED_FRAMES
        if expired in self._history:
            del self._history[expired]
            for key in [key for key in self._retransmission_state if key[0] == expired]:
                del self._retransmission_state[key]

        self._stats.frames_sent += 1
        if keyframe:
            self._stats.keyframes_sent += 1
        self._stats.packets_sent += len(packets)
        self._stats.bytes_sent += len(encrypted)
        return packets

    # -- feedback from the receiver ---------------------------------------

    def _expand_frame_id(self, low8: int, after: int) -> int:
        """Expand an 8-bit truncated frame id to the full id just after ``after``."""
        return after + 1 + ((low8 - (after + 1)) & 0xFF)

    def on_feedback(self, checkpoint_low8: int, losses: list[tuple[int, int, int]]) -> None:
        """Handle Cast RTCP feedback: acknowledge frames and retransmit lost packets."""
        now = time.monotonic()
        resend: list[bytes] = []
        with self._lock:
            self._stats.feedback_messages += 1
            latest = self._next_frame_id - 1
            checkpoint = latest - ((latest - checkpoint_low8) & 0xFF)
            if checkpoint > self._checkpoint:
                for frame_id in range(self._checkpoint + 1, checkpoint + 1):
                    self._history.pop(frame_id, None)
                self._retransmission_state = {
                    key: state for key, state in self._retransmission_state.items()
                    if key[0] > checkpoint
                }
                self._checkpoint = checkpoint
            for frame_id_low8, packet_id, bits in losses:
                self._stats.nack_entries += 1
                frame_id = self._expand_frame_id(frame_id_low8, self._checkpoint)
                packets = self._history.get(frame_id)
                if not packets:
                    self._stats.late_feedback_ignored += 1
                    continue
                if packet_id == PACKET_ID_ALL:
                    wanted = range(len(packets))
                else:
                    wanted = [packet_id] + [packet_id + 1 + i for i in range(8) if (bits >> i) & 1]
                for wanted_id in wanted:
                    if wanted_id >= len(packets):
                        continue
                    key = (frame_id, wanted_id)
                    last_sent, attempts = self._retransmission_state.get(key, (0.0, 0))
                    if (
                        attempts >= MAX_PACKET_RETRANSMISSIONS
                        or now - last_sent <= RETRANSMIT_MIN_INTERVAL_S
                    ):
                        continue
                    self._retransmission_state[key] = (now, attempts + 1)
                    resend.append(packets[wanted_id])
            self._stats.packets_retransmitted += len(resend)

        send = self._send
        if send is None:
            return
        for packet in resend:
            try:
                send(packet)
            except OSError as exc:
                log.debug("UDP retransmit failed: %s", exc)
                break

    def on_pli(self) -> None:
        """Handle a Picture Loss Indication: ask the encoder for a keyframe."""
        with self._lock:
            self._stats.pli_requests += 1
        if self.on_keyframe_needed is not None:
            self.on_keyframe_needed()
